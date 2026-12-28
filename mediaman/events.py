"""Notify authorized readers of committed changes and publish them to MQTT."""

import json
import logging
import os
import sqlite3
import threading
import time
from urllib.parse import quote

import paho.mqtt.client as mqtt
import psycopg2

_LOG = logging.getLogger(__name__)


class ContainerEvents:
    """Share one database monitor among waiting readers in each server process."""

    def __init__(self, store):
        """Start the publisher only when a broker is configured."""
        self.store = store
        self.condition = threading.Condition()
        self.generation = 0
        self.waiting = 0
        self.monitoring = False
        self.connected = threading.Event()
        self.stopped = threading.Event()
        self.client = None
        # Leave worker threads available for uploads, downloads and sign-ins.
        self.waiters = threading.BoundedSemaphore(8)
        if host := os.getenv("MEDIAMAN_MQTT_HOST"):
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            self.client.on_connect = self._connect
            self.client.on_disconnect = self._disconnect
            self.client.connect_async(host, int(os.getenv("MEDIAMAN_MQTT_PORT", "1883")))
            self.client.loop_start()
            self.publisher = threading.Thread(target=self._publish, daemon=True)
            self.publisher.start()

    def _connect(self, client, userdata, flags, reason, properties):
        if not reason.is_failure:
            self.connected.set()

    def _disconnect(self, client, userdata, flags, reason, properties):
        self.connected.clear()

    def _monitor(self):
        """Watch a single row while clients are waiting, including writes by the CLI."""
        while True:
            try:
                with self.store.change_monitor() as revision:
                    previous = object()
                    while True:
                        current = revision()
                        with self.condition:
                            if not self.waiting:
                                self.monitoring = False
                                return
                            # The first snapshot also covers a commit during startup.
                            if current != previous:
                                previous = current
                                self.generation += 1
                                self.condition.notify_all()
                            self.condition.wait(timeout=0.1)
            except (sqlite3.Error, psycopg2.Error):
                _LOG.exception("Could not monitor library changes")
                with self.condition:
                    if not self.waiting:
                        self.monitoring = False
                        return
                    self.condition.wait(timeout=1)

    def _publish(self):
        """Retry outstanding revisions after a broker or database interruption."""
        while not self.stopped.wait(1):
            if not self.connected.is_set():
                continue
            try:
                for row in self.store.pending_changes():
                    name, revision = row["container"], row["revision"]
                    topic = f"mediaman/containers/{quote(name, safe='')}/changed"
                    info = self.client.publish(
                        topic, json.dumps({"revision": revision}), qos=1,
                    )
                    info.wait_for_publish(timeout=5)
                    if not info.is_published():
                        break
                    self.store.acknowledge_change(name, revision)
            except (sqlite3.Error, psycopg2.Error, RuntimeError, ValueError):
                _LOG.exception("Could not publish container changes")

    def changes(self, digest, since, *, admin=False):
        """Hold the request until the reader's own revision changes or the wait expires."""
        if not since or not self.waiters.acquire(blocking=False):
            return self.store.change_state(digest, admin=admin)
        deadline = time.monotonic() + 20
        with self.condition:
            self.waiting += 1
            if not self.monitoring:
                self.monitoring = True
                threading.Thread(target=self._monitor, daemon=True).start()
        try:
            while True:
                with self.condition:
                    generation = self.generation
                state = self.store.change_state(digest, admin=admin)
                if state["revision"] != since or time.monotonic() >= deadline:
                    return state
                with self.condition:
                    self.condition.wait_for(
                        lambda: self.generation != generation, timeout=deadline - time.monotonic()
                    )
        finally:
            with self.condition:
                self.waiting -= 1
                if not self.waiting:
                    self.condition.notify_all()
            self.waiters.release()

    def close(self):
        """Stop the publisher and broker connection when the server exits."""
        if self.client:
            self.stopped.set()
            self.client.disconnect()
            self.publisher.join()
            self.client.loop_stop()
