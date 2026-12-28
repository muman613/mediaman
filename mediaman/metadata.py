"""Format resource metadata for the MediaMan interfaces."""

from decimal import Decimal, DecimalException
from fractions import Fraction

MEDIA_TYPES = {
    "video": "Video", "audio": "Audio", "image": "Image",
    "document": "Document", "file": "Other",
}


def kind(media_type):
    """Group a MIME type into a library category."""
    category = media_type.split("/", 1)[0]
    if category in ("video", "audio", "image"):
        return category
    if category == "text" or media_type.startswith((
        "application/pdf", "application/msword", "application/vnd.ms-",
        "application/vnd.openxmlformats-officedocument", "application/vnd.oasis.opendocument",
    )):
        return "document"
    return "file"


def size_label(size):
    """Format a byte count for the library and desktop browser."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024


def _duration(value):
    """Format seconds or a Matroska DURATION tag to millisecond precision."""
    if not value or len(value) > 64:
        return None
    try:
        if ":" in value:
            hours, minutes, seconds = value.split(":")
            value = int(hours) * 3600 + int(minutes) * 60 + Decimal(seconds)
        seconds = Decimal(value)
        if not seconds.is_finite() or not 0 <= seconds < 10**12:
            return None
        minutes, millis = divmod(round(seconds * 1000), 60000)
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{millis // 1000:02d}.{millis % 1000:03d}"
    except (ValueError, DecimalException):
        return None


def _rate(value):
    """Show a bitrate in kilobits per second when FFprobe supplies one."""
    if value and value.isdigit():
        return f"{int(value) / 1000:,.1f} kb/s"
    return None


def _track(stream, *, still_image):
    """Describe a stream without treating cover art as a playable video track."""
    tags = {key.lower(): value for key, value in stream.get("tags", {}).items()}
    category = stream.get("codec_type", "unknown")
    if stream.get("disposition", {}).get("attached_pic"):
        category = "cover art"
    elif category == "video" and (still_image or stream.get("disposition", {}).get("still_image")):
        category = "image"
    fields = {
        "Codec": stream.get("codec_name"),
        "Profile": stream.get("profile"),
        "Duration": _duration(stream.get("duration")) or _duration(tags.get("duration")),
        "Bitrate": _rate(stream.get("bit_rate")),
        "Encoder": tags.get("encoder"),
        "Language": tags.get("language") if tags.get("language") != "und" else None,
        "Title": tags.get("title"),
    }
    if stream.get("width") and stream.get("height"):
        fields["Resolution"] = f'{stream["width"]} × {stream["height"]}'
        fields["Aspect ratio"] = stream.get("display_aspect_ratio")
        fields["Pixel format"] = stream.get("pix_fmt")
        if category == "video":
            try:
                fps = Fraction(stream.get("avg_frame_rate", "0"))
                if fps > 0:
                    fields["Frame rate"] = f"{float(fps):.3f}".rstrip("0").rstrip(".") + " fps"
            except (ValueError, ZeroDivisionError):
                pass
    if category == "audio":
        fields["Channels"] = stream.get("channels")
        fields["Layout"] = stream.get("channel_layout")
        if stream.get("sample_rate"):
            fields["Sample rate"] = f'{stream["sample_rate"]} Hz'
        fields["Sample format"] = stream.get("sample_fmt")
        fields["Bit depth"] = stream.get("bits_per_raw_sample") or stream.get("bits_per_sample")
    return {
        "type": category.capitalize(),
        "index": stream["index"],
        "fields": {key: value for key, value in fields.items() if value},
    }


def media_details(report):
    """Group file properties and per-track fields for the resource page."""
    info = report["format"]
    tags = {key.lower(): value for key, value in info.get("tags", {}).items()}
    format_name = info["format_name"]
    still_image = format_name.endswith("_pipe")
    tracks = [_track(stream, still_image=still_image) for stream in report["streams"]]
    if still_image:
        format_name = format_name.removesuffix("_pipe").upper()
    elif format_name == "matroska,webm":
        format_name = "Matroska / WebM"
    elif format_name.startswith("mov,"):
        # FFprobe lists all aliases for the shared QuickTime/MP4 demuxer.
        format_name = "QuickTime" if tags.get("major_brand") == "qt  " else "QuickTime / MP4"
    fields = {
        "Format": format_name,
        "Duration": _duration(info.get("duration")),
        "Bitrate": _rate(info.get("bit_rate")),
        "Tracks": len(tracks),
        "Chapters": len(report.get("chapters", [])),
        "Encoder": tags.get("encoder"),
        "Title": tags.get("title"),
    }
    return {
        "fields": {key: value for key, value in fields.items() if value},
        "tracks": tracks,
    }


def media_summary(report):
    """Keep listings compact even for files with many streams or large tags."""
    details = media_details(report)
    summary = {key: value for key, value in details["fields"].items() if key not in ("Title", "Encoder")}
    for track in details["tracks"]:
        category = track["type"]
        if category in ("Video", "Audio", "Image") and category not in summary:
            fields = track["fields"]
            summary[category] = " · ".join(
                fields[key] for key in ("Codec", "Resolution", "Layout", "Sample rate") if key in fields
            )
    return summary


def properties_label(item):
    """Display the compact catalog properties in desktop clients."""
    return " · ".join(f"{key} {value}" for key, value in item.get("properties", {}).items())
