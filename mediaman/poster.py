"""Extract a static midpoint frame from a database-backed video."""

import math
import subprocess
from tempfile import NamedTemporaryFile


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
