"""Format resource metadata for the MediaMan interfaces."""

MEDIA_TYPES = {
    "video": "Video", "audio": "Audio", "image": "Image",
    "document": "Document", "file": "Other",
}


def properties_label(item):
    """Display the compact catalog properties in client listings."""
    return " · ".join(f"{key} {value}" for key, value in item.get("properties", {}).items())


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
