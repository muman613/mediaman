"""Create bounded JPEG previews for database-backed images and videos."""

import math
import subprocess
from tempfile import NamedTemporaryFile

import psycopg2
from flask import Response, abort

from .metadata import kind


def thumbnail(store, resource):
    """Serve a cached preview of an already authorized resource."""
    category = kind(resource["media_type"])
    if category not in ("image", "video"):
        abort(404)
    resource_id = resource["id"]
    jpeg = store.video_poster(resource_id)
    if jpeg is None:
        try:
            chunks = store.stream(resource_id, 0, resource["size"])
            jpeg = midpoint_jpeg(chunks) if category == "video" else image_jpeg(chunks)
            store.cache_video_poster(resource_id, jpeg, media_type=resource["media_type"])
        except (OSError, subprocess.TimeoutExpired):
            abort(503)
        except psycopg2.errors.ForeignKeyViolation:
            abort(404)
    if not jpeg:
        abort(404)
    return Response(jpeg, mimetype="image/jpeg")


def image_jpeg(chunks):
    """Decode one raster frame without following file references or playlists."""
    with NamedTemporaryFile() as source:
        for chunk in chunks:
            source.write(chunk)
        source.flush()
        frame = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", "png_pipe,jpeg_pipe,webp_pipe,gif,bmp_pipe,tiff_pipe",
             "-threads", "2", "-i", source.name, "-frames:v", "1",
             "-vf", "scale=480:480:force_original_aspect_ratio=decrease",
             "-c:v", "mjpeg", "-q:v", "4", "-f", "image2pipe", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
        )
        return frame.stdout if frame.returncode == 0 else b""


def midpoint_jpeg(chunks) -> bytes:
    """Return a JPEG or empty bytes when the video has no readable midpoint."""
    # A seekable input lets FFmpeg read indexes at the end of a file and
    # jump to the midpoint without decoding the entire first half.
    with NamedTemporaryFile() as source:
        for chunk in chunks:
            source.write(chunk)
        source.flush()
        # Limit uploads to standalone video containers, excluding playlists.
        options = [
            "-v", "error", "-protocol_whitelist", "file",
            "-format_whitelist", "mov,matroska,avi,mpeg,mpegts,flv,ogg,asf",
        ]
        probe = subprocess.run(
            ["ffprobe", *options, "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", source.name],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
        )
        try:
            duration = float(probe.stdout)
        except ValueError:
            return b""
        if probe.returncode or not math.isfinite(duration) or duration <= 0:
            return b""
        frame = subprocess.run(
            ["ffmpeg", "-nostdin", *options, "-ss", str(duration / 2),
             "-threads", "2", "-i", source.name, "-map", "0:V:0",
             "-frames:v", "1", "-vf", "scale=960:960:force_original_aspect_ratio=decrease",
             "-c:v", "mjpeg", "-q:v", "3", "-f", "image2pipe", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
        )
        return frame.stdout if frame.returncode == 0 else b""
