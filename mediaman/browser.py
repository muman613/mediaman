"""Explore a remote MediaMan catalog in a Tk desktop window."""

import tkinter as tk
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import filedialog, messagebox, ttk

import click

from . import credentials
from .client import AccessDenied, download_resource, library_changed, read_catalog, server_origin
from .metadata import MEDIA_TYPES, kind, properties_label, size_label

_INK = "#182439"
_BLUE = "#2059dc"
_MUTED = "#53657c"
_BG = "#f4f7fb"
_LINE = "#dbe3ef"
_WHITE = "#ffffff"


def _icon(name, scale=1):
    """Draw a small folder or file icon using Tk's built-in image format."""
    colors = {
        "container": "#2059dc", "folder": "#e7a12c", "video": "#6052cb",
        "audio": "#9756c2", "image": "#18866b", "document": "#397ebc", "file": "#65758b",
    }
    image = tk.PhotoImage(width=24, height=24)
    color = colors[name]
    if name in ("container", "folder"):
        image.put(color, to=(1, 4, 11, 20))
        image.put(color, to=(1, 7, 23, 20))
        image.put("#ffffff", to=(2, 9, 22, 10))
        if name == "container":
            image.put("#ffffff", to=(9, 13, 15, 15))
    else:
        image.put(color, to=(4, 2, 20, 22))
        for y in (7, 11, 15):
            image.put(_WHITE, to=(7, y, 17, y + 1))
    return image.zoom(scale) if scale > 1 else image


def _label(parent, text, *, color=_INK, size=11, bold=False, **options):
    return tk.Label(parent, text=text, bg=parent["bg"], fg=color, anchor="w",
                    font=("TkDefaultFont", size, "bold" if bold else "normal"), **options)


def _button(parent, text, command, *, primary=False):
    return tk.Button(
        parent, text=text, command=command, cursor="hand2", relief="flat",
        bg=_BLUE if primary else _WHITE, fg=_WHITE if primary else _INK,
        activebackground="#1547b8" if primary else "#e7efff",
        activeforeground=_WHITE if primary else _BLUE, padx=14, pady=7,
        highlightthickness=1, highlightbackground=_BLUE if primary else _LINE,
        highlightcolor=_BLUE, font=("TkDefaultFont", 10, "bold"),
    )


class Browser:
    """Display a token-scoped catalog and keep network operations off the Tk thread."""

    def __init__(self, root, url, ca_file, token):
        self.root = root
        self.ca_file = ca_file
        self.url = tk.StringVar(value=url)
        self.token = tk.StringVar(value=token)
        self.session_token = ""
        self.remember = tk.BooleanVar(value=False)
        self.status = tk.StringVar()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.updates = ThreadPoolExecutor(max_workers=1)
        self.root.title("MediaMan")
        self.root.geometry("1050x690")
        self.root.minsize(720, 540)
        self.columns = 0
        self.root.configure(bg=_BG)
        self.icons = {name: _icon(name, 2) for name in (*MEDIA_TYPES, "container", "folder")}
        self.tree_icons = {name: _icon(name) for name in ("container", "folder")}
        self._sign_in()

    def _sign_in(self):
        self.page = tk.Frame(self.root, bg=_BG)
        self.page.pack(fill="both", expand=True)
        panel = tk.Frame(self.page, bg=_WHITE, padx=38, pady=24, highlightthickness=1,
                         highlightbackground=_LINE)
        panel.place(relx=.5, rely=.5, anchor="center", width=460)
        _label(panel, "MediaMan", color=_BLUE, bold=True, size=15).pack(fill="x")
        _label(panel, "Connect to your library", bold=True, size=19).pack(fill="x", pady=(12, 18))
        self.fields = []
        for title, variable in (("Server", self.url), ("Access token", self.token)):
            _label(panel, title, bold=True, size=10).pack(fill="x")
            field = tk.Entry(panel, textvariable=variable, relief="flat", bg=_BG, fg=_INK,
                             highlightthickness=1, highlightbackground=_LINE, highlightcolor=_BLUE,
                             font=("TkDefaultFont", 11), show="•" if variable is self.token else "")
            field.pack(fill="x", ipady=9, pady=(5, 12))
            field.bind("<Return>", lambda event: self.connect.invoke())
            self.fields.append(field)
        field.focus_set()
        if sys.platform == "linux":
            save = tk.Checkbutton(panel, text="Save in GNOME Keyring", variable=self.remember,
                                  bg=_WHITE, fg=_INK, activebackground=_WHITE, anchor="w",
                                  cursor="hand2", font=("TkDefaultFont", 10))
            save.pack(fill="x")
            self.fields.append(save)
        self.connect = _button(panel, "Connect", self._load, primary=True)
        self.connect.pack(fill="x", pady=(6, 0))
        if sys.platform == "linux":
            actions = tk.Frame(panel, bg=_WHITE)
            actions.pack(fill="x", pady=(10, 0))
            unlock = _button(actions, "Unlock & connect", self._unlock)
            unlock.pack(side="left", fill="x", expand=True)
            forget = _button(actions, "Forget token", self._forget)
            forget.pack(side="right", padx=(10, 0))
            self.fields.extend((unlock, forget))
        _label(panel, "", textvariable=self.status, color=_MUTED, size=10,
               wraplength=380, justify="left").pack(fill="x", pady=(12, 0))

    def _run(self, task, complete, message, *, progress=None):
        """Poll the worker from Tk so the worker never touches window objects."""
        self.status.set(message)
        page = self.page
        controls = [self.connect, *self.fields]
        if not self.fields:
            controls.append(self.sign_out)
        for control in controls:
            control.config(state="disabled")
        future = self.worker.submit(task)
        if progress is not None:
            bar = ttk.Progressbar(page, mode="indeterminate")
            bar.pack(side="bottom", fill="x", padx=20)
            bar.start()

        def poll():
            if page is not self.page:
                return
            if progress is not None:
                total = None
                try:
                    while True:
                        done, total = progress.get_nowait()
                except Empty:
                    pass
                if total:
                    bar.stop()
                    bar.config(mode="determinate", maximum=total, value=done)
            if not future.done():
                self.root.after(50, poll)
                return
            if progress is not None:
                bar.destroy()
            for control in controls:
                control.config(state="normal")
            try:
                result = future.result()
            except click.ClickException as error:
                message = error.format_message()
                if "HTTP 401" in message:
                    message = "Access denied (401). Check your token or sign out and reconnect."
                self.status.set(message)
            except (ValueError, TypeError, KeyError, AttributeError):
                self.status.set("The server returned an invalid catalog. Check the server address.")
            else:
                self.status.set("")
                complete(result)

        self.root.after(50, poll)

    def _unlock(self):
        url = self.url.get().strip()

        def connect():
            token = credentials.read_token(url)
            return self._catalog(url, token), token

        self._run(connect, self._signed_in, "Unlocking the MediaMan keyring…")

    def _forget(self):
        try:
            url = server_origin(self.url.get().strip(), require_tls=True)
        except click.ClickException as error:
            self.status.set(error.format_message())
            return
        if messagebox.askyesno("Forget token", f"Remove the saved token for {url}?",
                               parent=self.root, default="no"):
            self._run(lambda: credentials.forget_token(url),
                      lambda result: self.status.set("No saved token for this server."),
                      "Removing the saved token…")

    def _catalog(self, url, token):
        return read_catalog(url, token, ca_file=self.ca_file, require_tls=True, include_revision=True)

    def _load(self):
        url = self.url.get().strip()
        if not self.fields:
            self._run(lambda: self._catalog(url, self.session_token), self._show_library, "Refreshing…")
            return
        token = self.token.get().strip()
        if not token:
            self.status.set("Enter your user token.")
            return
        save = self.remember.get()

        def connect():
            catalog = self._catalog(url, token)
            if save:
                credentials.store_token(url, token)
            return catalog, token

        self._run(connect, self._signed_in, "Connecting…" if not save else "Connecting and saving token…")

    def _signed_in(self, result):
        catalog, self.session_token = result
        self.token.set("")
        self.remember.set(False)
        self._show_library(catalog)

    def _show_library(self, catalog):
        location = ""
        if not self.fields and self.tree.selection():
            location = self.paths[self.tree.selection()[0]]
        self.fields.clear()
        self.page.destroy()
        self.page = tk.Frame(self.root, bg=_BG)
        self.page.pack(fill="both", expand=True)
        bar = tk.Frame(self.page, bg=_WHITE, padx=22, pady=14)
        bar.pack(fill="x")
        _label(bar, "MediaMan", color=_BLUE, bold=True, size=16).pack(side="left")
        self.sign_out = _button(bar, "Sign out", self._logout)
        self.sign_out.pack(side="right")
        self.connect = _button(bar, "Refresh", self._load)
        self.connect.pack(side="right", padx=12)
        _label(bar, catalog["username"] or "Application token", bold=True).pack(side="right", padx=8)
        _label(self.page, "", textvariable=self.status, color=_MUTED, size=10,
               wraplength=650, justify="left").pack(side="bottom", fill="x", padx=20, pady=8)

        sidebar = tk.Frame(self.page, bg=_WHITE, padx=12, pady=20, width=245)
        sidebar.pack(side="left", fill="y", pady=(1, 0))
        sidebar.pack_propagate(False)
        _label(sidebar, "Containers", bold=True, size=12).pack(fill="x", padx=8, pady=(0, 12))
        style = ttk.Style()
        style.configure("Library.Treeview", rowheight=34, background=_WHITE, foreground=_INK,
                        fieldbackground=_WHITE, borderwidth=0)
        style.map("Library.Treeview", background=[("selected", "#e7efff")],
                  foreground=[("selected", _BLUE)])
        self.tree = ttk.Treeview(sidebar, show="tree", selectmode="browse", style="Library.Treeview")
        self.tree.column("#0", width=210, minwidth=0)
        scroll = ttk.Scrollbar(sidebar, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both", expand=True)

        main = tk.Frame(self.page, bg=_BG, padx=22, pady=20)
        main.pack(fill="both", expand=True)
        self.heading = _label(main, "", size=19, bold=True, justify="left")
        self.heading.pack(fill="x")
        self.up = _button(main, "↑  Up", self._up)
        self.up.pack(anchor="w", pady=10)
        self.canvas = tk.Canvas(main, bg=_BG, highlightthickness=0)
        scroll = ttk.Scrollbar(main, command=self.canvas.yview)
        scroll.pack(side="right", fill="y")
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.pack(fill="both", expand=True)
        self.tiles = tk.Frame(self.canvas, bg=_BG)
        self.canvas.create_window(0, 0, window=self.tiles, anchor="nw")
        self.tiles.bind("<Configure>", lambda event: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._layout)
        self.tree.bind("<<TreeviewSelect>>", self._browse)
        self.root.bind("<BackSpace>", self._up)
        self.root.bind("<Alt-Up>", self._up)
        self.root.bind("<Button-4>", lambda event: self._scroll(event, -2))
        self.root.bind("<Button-5>", lambda event: self._scroll(event, 2))
        self.root.bind("<MouseWheel>", lambda event: self._scroll(event, -1 if event.delta > 0 else 1))
        self.paths = {}
        self._populate(catalog["containers"], location)
        if catalog.get("revision"):
            self._watch_library(catalog["revision"])

    def _watch_library(self, revision):
        """Refresh the current library in the background until the reader signs out."""
        page = self.page
        url = self.url.get().strip()
        token = self.session_token

        def fetch_update():
            if library_changed(url, token, revision, ca_file=self.ca_file):
                return self._catalog(url, token)

        def check():
            if page is not self.page:
                return
            started = time.monotonic()
            future = self.updates.submit(fetch_update)

            def poll():
                nonlocal revision
                if page is not self.page:
                    return
                if not future.done():
                    self.root.after(50, poll)
                    return
                try:
                    catalog = future.result()
                    if catalog:
                        if self.containers != catalog["containers"]:
                            selected = self.tree.selection()
                            location = self.paths[selected[0]] if selected else ""
                            self._populate(catalog["containers"], location)
                        revision = catalog["revision"]
                        self.root.after(0, check)
                        return
                except AccessDenied as error:
                    self._logout()
                    self.status.set(error.format_message())
                    return
                except (click.ClickException, ValueError, KeyError, TypeError):
                    # Retry a failed connection without clearing the current view.
                    self.root.after(1000, check)
                    return
                # A busy server may return immediately instead of holding the request.
                delay = max(0, 250 - int((time.monotonic() - started) * 1000))
                self.root.after(delay, check)

            self.root.after(50, poll)

        check()

    def _populate(self, containers, location):
        """Rebuild the tree in place and restore the reader's current folder when possible."""
        expanded = {path for node, path in self.paths.items() if self.tree.item(node, "open")}
        position = self.canvas.yview()[0]
        self.tree.delete(*self.tree.get_children())
        self.containers = containers
        self.files = defaultdict(list)
        self.paths = {"library": ""}
        self.tree.insert("", "end", iid="library", text="All containers", open=True)
        for name, info in sorted(containers.items()):
            node = self.tree.insert("library", "end", text=name, image=self.tree_icons["container"])
            self.paths[node] = name
            folders = {"": node}
            for path in sorted(info["folders"]):
                parent, _, label = path.rpartition("/")
                child = self.tree.insert(folders[parent], "end", text=label, image=self.tree_icons["folder"])
                self.paths[child] = name + "/" + path
                folders[path] = child
            for item in info["resources"]:
                self.files[folders[item["folder"]]].append(item)
        for node, path in self.paths.items():
            if path in expanded:
                self.tree.item(node, open=True)
        selected = next((node for node, path in self.paths.items() if path == location), "library")
        self._select(selected)
        if self.paths[selected] == location and position:
            self.canvas.after_idle(self.canvas.yview_moveto, position)

    def _select(self, node):
        self.tree.selection_set(node)
        self.tree.focus(node)
        self.tree.see(node)

    def _scroll(self, event, steps):
        if event.widget is self.canvas or event.widget.master is self.tiles:
            self.canvas.yview_scroll(steps, "units")

    def _up(self, event=None):
        selected = self.tree.selection()
        if selected and (parent := self.tree.parent(selected[0])):
            self._select(parent)

    def _browse(self, event):
        selected = self.tree.selection()
        if not selected:
            return
        node = selected[0]
        self.heading.config(text=self.paths[node] or "All containers",
                            wraplength=max(300, self.canvas.winfo_width()))
        self.up.config(state="disabled" if node == "library" else "normal")
        for tile in self.tiles.winfo_children():
            tile.destroy()
        for child in self.tree.get_children(node):
            label = self.tree.item(child, "text")
            if node == "library":
                info = self.containers[label]
                visibility = "Public" if info["public"] else "Private"
                count = len(info["resources"])
                subtitle = f"{visibility}  ·  {count} file{'s' if count != 1 else ''}"
                icon = "container"
            else:
                subtitle = "Folder"
                icon = "folder"
            self._tile(label, subtitle, icon, lambda child=child: self._select(child))
        for item in self.files[node]:
            category = kind(item["media_type"])
            subtitle = f"{MEDIA_TYPES[category]}  ·  {size_label(item['size'])}"
            self._tile(item["filename"], subtitle, category, lambda item=item: self._detail(item))
        if not self.tiles.winfo_children():
            text = "No accessible containers" if node == "library" else "This container is empty"
            _label(self.tiles, text, color=_MUTED).pack(pady=24)
        self._layout()
        self.canvas.yview_moveto(0)

    def _tile(self, name, subtitle, icon, command):
        tile = _button(self.tiles, name + "\n" + subtitle, command)
        tile.configure(image=self.icons[icon], compound="top", wraplength=166, justify="center",
                       pady=18, padx=8, font=("TkDefaultFont", 10), activebackground="#e7efff")
        tile.bind("<FocusIn>", lambda event: self._reveal(tile))

    def _reveal(self, tile):
        height = self.tiles.winfo_height()
        top = tile.winfo_y()
        bottom = top + tile.winfo_height()
        if top < self.canvas.canvasy(0):
            self.canvas.yview_moveto(top / height)
        elif bottom > self.canvas.canvasy(self.canvas.winfo_height()):
            self.canvas.yview_moveto((bottom - self.canvas.winfo_height()) / height)

    def _layout(self, event=None):
        width = self.canvas.winfo_width()
        columns = max(1, width // 192)
        for column in range(self.columns):
            self.tiles.grid_columnconfigure(column, minsize=0)
        self.columns = columns
        for column in range(columns):
            self.tiles.grid_columnconfigure(column, minsize=width // columns)
        for index, tile in enumerate(self.tiles.winfo_children()):
            if isinstance(tile, tk.Button):
                tile.grid(row=index // columns, column=index % columns, padx=5, pady=5,
                          sticky="nsew")

    def _detail(self, item):
        window = tk.Toplevel(self.page, bg=_WHITE, padx=26, pady=24)
        window.title("File details · MediaMan")
        window.transient(self.root)
        window.grab_set()
        window.bind("<Escape>", lambda event: window.destroy())
        _label(window, item["filename"], bold=True, size=16, wraplength=460,
               justify="left").pack(fill="x", pady=(0, 16))
        for title, value in (
            ("Path", item["path"]), ("Type", item["media_type"]), ("Size", size_label(item["size"])),
            ("Media properties", properties_label(item)),
            ("Modified", item["last_modified"]), ("Creator", item["creator"]),
            ("Description", item["description"]), ("ID", item["id"]),
        ):
            if value:
                _label(window, title, bold=True, size=10).pack(fill="x")
                _label(window, value, color=_MUTED, wraplength=460, justify="left",
                       size=10).pack(fill="x", pady=(0, 10))
        download = _button(window, "Download", lambda: self._download(window, item), primary=True)
        download.pack(side="right")
        if self.connect["state"] == "disabled":
            download.config(state="disabled")
        _button(window, "Close", window.destroy).pack(side="right", padx=8)

    def _download(self, window, item):
        filename = filedialog.asksaveasfilename(parent=window, initialfile=item["filename"],
                                                confirmoverwrite=True)
        if not filename:
            return
        window.destroy()
        url, token = self.url.get().strip(), self.session_token
        target = Path(filename)
        progress = SimpleQueue()
        self._run(lambda: download_resource(url, token, item["id"], target, ca_file=self.ca_file,
                                            progress=lambda done, total: progress.put((done, total))),
                  lambda result: self.status.set(f"Saved {target}"), "Downloading…", progress=progress)

    def _logout(self):
        self.root.unbind("<BackSpace>")
        self.root.unbind("<Alt-Up>")
        self.root.unbind("<Button-4>")
        self.root.unbind("<Button-5>")
        self.root.unbind("<MouseWheel>")
        self.token.set("")
        self.session_token = ""
        self.remember.set(False)
        self.status.set("")
        self.files.clear()
        self.containers = {}
        self.paths.clear()
        self.page.destroy()
        self._sign_in()


def launch(url, ca_file, token):
    """Start the desktop browser with an optional private CA and a prefilled token."""
    try:
        root = tk.Tk()
    except tk.TclError as error:
        raise click.ClickException(f"Could not open the desktop window: {error}") from error
    browser = Browser(root, url, ca_file, token)
    try:
        root.mainloop()
    finally:
        browser.updates.shutdown(wait=False, cancel_futures=True)
        browser.worker.shutdown(wait=False, cancel_futures=True)
