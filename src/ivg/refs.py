"""Reference files: local paths or URLs, typed as image, video or audio."""

from __future__ import annotations

import json
import mimetypes
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from ivg.paths import IvgError

MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
}
LIMITS = {"image": 20 * 1024 * 1024, "video": 100 * 1024 * 1024, "audio": 50 * 1024 * 1024}


def _is_url(text: str) -> bool:
    return text.startswith(("https://", "http://"))


def probe(src: str, timeout: float = 30) -> dict:
    """ffprobe a file or URL: seconds, width, height, has_audio. Empty on failure."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", src],
            capture_output=True,
            timeout=timeout,
            check=True,
        ).stdout
        info = json.loads(out)
    except (subprocess.SubprocessError, OSError, ValueError):
        return {}
    result: dict = {}
    fmt = info.get("format") or {}
    try:
        result["seconds"] = float(fmt["duration"])
    except (KeyError, ValueError, TypeError):
        pass
    for stream in info.get("streams") or []:
        if stream.get("codec_type") == "video" and "width" not in result:
            if stream.get("disposition", {}).get("attached_pic"):
                continue
            result["width"] = int(stream.get("width") or 0)
            result["height"] = int(stream.get("height") or 0)
            if "seconds" not in result and stream.get("duration"):
                try:
                    result["seconds"] = float(stream["duration"])
                except ValueError:
                    pass
        if stream.get("codec_type") == "audio":
            result["has_audio"] = True
    result.setdefault("has_audio", False)
    return result


def parse_ref(value, want: str | None = None, probe_media: bool = True) -> dict:
    """Turn 'path', 'https://...', 'video:path' or a dict into a reference record."""
    if isinstance(value, dict):
        src = value.get("src") or value.get("path") or value.get("url")
        kind = value.get("type")
    else:
        src, kind = str(value), None
        head, sep, rest = src.partition(":")
        if sep and head in ("image", "video", "audio"):
            kind, src = head, rest
    if not src:
        raise IvgError("A reference is empty.", code="bad_ref")
    if _is_url(src):
        parts = urlsplit(src)
        if parts.scheme != "https":
            raise IvgError(f"Reference URLs must be https: {src}", code="bad_ref")
        suffix = Path(parts.path).suffix.lower()
        mime = MIME.get(suffix)
        kind = kind or (mime.split("/")[0] if mime else None)
        if kind is None:
            raise IvgError(
                f"Can't tell if {src} is an image, video or audio. Prefix it: image:{src}",
                code="bad_ref",
            )
        ref = {"type": kind, "src": src, "url": src, "local": False, "mime": mime}
    else:
        path = Path(src).expanduser().resolve()
        if not path.is_file():
            raise IvgError(f"Reference file not found: {src}", code="bad_ref")
        mime = MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0]
        if not mime or mime.split("/")[0] not in ("image", "video", "audio"):
            raise IvgError(
                f"{path.name}: use PNG/JPEG/WEBP images, MP4/MOV/WEBM videos or MP3/WAV/M4A audio.",
                code="bad_ref",
            )
        kind = kind or mime.split("/")[0]
        if mime.split("/")[0] != kind:
            raise IvgError(f"{path.name} is not a{'n' if kind[0] in 'aeiou' else ''} {kind} file.", code="bad_ref")
        size = path.stat().st_size
        if not 0 < size <= LIMITS[kind]:
            raise IvgError(f"{path.name} is empty or over {LIMITS[kind] // (1024 * 1024)} MiB.", code="bad_ref")
        ref = {"type": kind, "src": str(path), "path": str(path), "local": True, "mime": mime, "bytes": size}
    if want and ref["type"] != want:
        raise IvgError(f"{src} must be an {want}.", code="bad_ref")
    if probe_media and ref["type"] in ("video", "audio"):
        info = probe(ref["src"])
        if "seconds" in info:
            ref["seconds"] = round(info["seconds"], 3)
        if ref["type"] == "video" and info.get("width"):
            ref["pixels"] = info["width"] * info["height"]
    return ref
