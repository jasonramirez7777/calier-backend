"""Only image (including GIF) and video assets belong in the download folder."""

from pathlib import PurePosixPath
from urllib.parse import urlsplit

MEDIA_EXTENSIONS = {
    ".avif": "image/avif", ".apng": "image/apng", ".bmp": "image/bmp",
    ".gif": "image/gif", ".heic": "image/heic", ".heif": "image/heif",
    ".ico": "image/x-icon", ".cur": "image/x-icon", ".jfif": "image/jpeg",
    ".jpeg": "image/jpeg", ".jpg": "image/jpeg", ".jxl": "image/jxl",
    ".png": "image/png", ".svg": "image/svg+xml", ".webp": "image/webp",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".avi": "video/x-msvideo",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".ogv": "video/ogg", ".webm": "video/webm", ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg", ".mkv": "video/x-matroska", ".ts": "video/mp2t",
    ".m2ts": "video/mp2t", ".mts": "video/mp2t", ".m4s": "video/iso.segment",
    ".3gp": "video/3gpp", ".3g2": "video/3gpp2",
}
MEDIA_KINDS = {"image", "img", "video", "css-image"}
NON_MEDIA_KINDS = {"document", "page", "main_frame", "sub_frame", "iframe",
                   "script", "stylesheet", "font", "audio", "track"}
GENERIC_TYPES = {"", "application/octet-stream", "binary/octet-stream",
                 "application/binary", "application/x-download"}


def sniff_media_type(data: bytes) -> str | None:
    """Identify extensionless binary images without trusting arbitrary file bodies."""
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if data[4:8] == b"ftyp":
        return "image/avif" if data[8:12] in {b"avif", b"avis"} else "video/mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    return None


def is_media_candidate(url: str, kind: str = "other") -> bool:
    if kind in NON_MEDIA_KINDS:
        return False
    return kind in MEDIA_KINDS or PurePosixPath(urlsplit(url).path).suffix.lower() in MEDIA_EXTENSIONS


def media_content_type(content_type: str, *urls: str) -> str | None:
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime.startswith(("image/", "video/")):
        return mime
    if mime in {"application/mp4", "application/x-matroska"}:
        return "video/mp4" if mime == "application/mp4" else "video/x-matroska"
    # Explicit HTML/JS/CSS/font/JSON/audio responses always lose to the MIME type,
    # even if the URL looks like an image or a video (e.g. an HTML login page).
    if mime in GENERIC_TYPES:
        for url in urls:
            if inferred := MEDIA_EXTENSIONS.get(PurePosixPath(urlsplit(url).path).suffix.lower()):
                return inferred
    return None
