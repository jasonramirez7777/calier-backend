"""URL normalization and portable, collision-resistant output paths."""

import hashlib
import re
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlsplit, urlunsplit

from .media import MEDIA_EXTENSIONS

RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10))}
MIME_EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/svg+xml": ".svg", "image/avif": ".avif",
    "image/x-icon": ".ico", "video/mp4": ".mp4", "video/webm": ".webm",
    "image/apng": ".apng", "image/bmp": ".bmp", "image/tiff": ".tiff",
    "image/heic": ".heic", "image/heif": ".heif", "image/jxl": ".jxl",
    "video/quicktime": ".mov", "video/ogg": ".ogv", "video/mpeg": ".mpeg",
    "video/x-msvideo": ".avi", "video/x-matroska": ".mkv",
    "video/mp2t": ".ts", "video/iso.segment": ".m4s",
    "video/3gpp": ".3gp", "video/3gpp2": ".3g2",
}


def normalize_url(value: str, base_url: str = "") -> str:
    value = urldefrag(urljoin(base_url, value.strip()))[0]
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Only absolute HTTP and HTTPS resource URLs are supported.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs containing credentials are not supported.")
    if any(ord(c) < 32 for c in value) or "\\" in value:
        raise ValueError("Invalid characters in URL.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid URL port.") from exc
    host = parsed.hostname.encode("idna").decode("ascii").lower()
    if ":" in host:
        host = f"[{host}]"
    if port and not (parsed.scheme == "http" and port == 80 or parsed.scheme == "https" and port == 443):
        host += f":{port}"
    return urlunsplit((parsed.scheme.lower(), host, parsed.path or "/", parsed.query, ""))


def safe_name(value: str, limit: int = 70) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", unquote(value))
    value = value.strip(" .")[:limit].rstrip(" .") or "resource"
    if value.split(".")[0].upper() in RESERVED or value in {".", ".."}:
        value = "_" + value
    return value


def subfolder_path(root: Path, value: str) -> Path:
    """Allow relative subfolders, never absolute paths, traversal, or Windows drives."""
    if not value.strip():
        return root.resolve()
    parts = value.replace("\\", "/").split("/")
    if len(value) > 120 or any(not p or p in {".", ".."} or p != safe_name(p, 70) for p in parts):
        raise ValueError("Use a relative folder name without '..' or reserved filename characters.")
    path = root.joinpath(*parts).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Folder must stay inside the configured output directory.")
    return path


def website_folder(root: Path, page_url: str) -> Path:
    hostname = urlsplit(normalize_url(page_url)).hostname
    name = safe_name(hostname, 70)
    if len(hostname) > 70:
        name = name[:58] + "--" + hashlib.sha256(hostname.encode()).hexdigest()[:10]
    return subfolder_path(root, name)


def resource_path(folder: Path, url: str, content_type: str) -> Path:
    parsed = urlsplit(url)
    name = safe_name(parsed.path.rsplit("/", 1)[-1] or "index", 65)
    suffix = Path(name).suffix
    mime = content_type.split(";", 1)[0].strip().lower()
    if suffix.lower() not in MEDIA_EXTENSIONS:
        suffix = MIME_EXTENSIONS.get(mime, ".bin")
        stem = name
    else:
        stem = name[:-len(suffix)]
    digest = hashlib.sha256(url.encode()).hexdigest()[:20]
    # The page website owns the folder, even when the asset comes from a CDN.
    path = folder / f"{stem}--{digest}{suffix}"
    if not path.resolve().is_relative_to(folder.resolve()):
        raise ValueError("Resource path escapes the capture directory.")
    return path
