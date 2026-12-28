"""Deliver background work to MediaMan's PySide6 windows on the GUI thread."""

import click
from PySide6.QtCore import QTimer


def watch_future(parent, future, complete, failed):
    """Poll a worker without accessing Qt widgets from a worker thread."""
    timer = QTimer(parent)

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
            failed(error)
        else:
            complete(result)

    timer.timeout.connect(poll)
    timer.start(50)
