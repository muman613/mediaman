"""Extract file and stream metadata from untrusted, database-backed media."""

import json
import subprocess
from contextlib import ExitStack
from tempfile import NamedTemporaryFile

# Only allow standalone formats. A playlist or image sequence could otherwise
# make the file protocol open unrelated files on the server.
_FORMATS = (
    "mov,matroska,avi,mpeg,mpegts,flv,ogg,asf,mxf,nut,rm,"
    "mp3,wav,flac,aac,ac3,eac3,dts,aiff,au,ape,amr,ac4,tta,wv,caf,"
    "h264,hevc,av1,ivf,m4v,mpegvideo,vc1,dirac,"
    "png_pipe,jpeg_pipe,webp_pipe,gif,bmp_pipe,tiff_pipe,apng,jpegls_pipe,"
    "jpeg2000_pipe,exr_pipe,psd_pipe,ico,dds_pipe,targa_pipe,pbm_pipe,pgm_pipe,"
    "ppm_pipe,heif,heic,avif,srt,ass,webvtt"
)


def probe(chunks):
    """Inspect a byte stream once, returning the FFprobe report or None.

    A seekable file lets FFprobe read indexes at the end of the media. When
    staging fails, keep consuming the iterator so the import can still finish.
    """
    with ExitStack() as files:
        try:
            source = files.enter_context(NamedTemporaryFile())
        except OSError:
            source = None
        # Keep iterator errors outside the probe error handler. An incomplete
        # upload must roll back even when FFprobe is unavailable.
        for chunk in chunks:
            if source is None:
                continue
            try:
                source.write(chunk)
            except OSError:
                source = None
        if source is None:
            return None
        try:
            source.flush()
            return _inspect(source.name)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None


def _inspect(path):
    """Read all static metadata, including stream groups on newer FFmpeg."""
    command = [
        "ffprobe", "-v", "error", "-protocol_whitelist", "file",
        "-format_whitelist", _FORMATS, "-show_format", "-show_streams",
        "-show_programs", "-show_chapters", "-of", "json", "-i", path,
    ]
    options = dict(capture_output=True, timeout=15)
    result = subprocess.run([*command, "-show_stream_groups"], **options)
    if result.returncode and b"show_stream_groups" in result.stderr:
        result = subprocess.run(command, **options)
    if result.returncode:
        return None
    report = json.loads(result.stdout)
    if not report.get("format", {}).get("format_name") or not report.get("streams"):
        return None
    # The temporary name has no meaning once the file has been removed.
    report["format"].pop("filename", None)
    return report
