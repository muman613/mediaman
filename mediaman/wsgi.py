"""Expose the production MediaMan application to Gunicorn."""

import os
from pathlib import Path

from .api import create_app

app = create_app(Path(os.environ["MEDIAMAN_DATA_DIR"]))
