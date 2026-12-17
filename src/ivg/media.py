"""Checks on delivered files and the frame grid (contact sheet) for videos."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ivg.refs import probe

RES_SHORT_SIDE = {"480p": 480, "672p": 672, "720p": 720, "768p": 768, "1080p": 1080, "4k": 2160}
IMAGE_LONG_SIDE = {"1K": 1024, "1.5K": 1536, "2K": 2048, "4K": 4096, "8K": 8192}


def _ratio(aspect: str) -> float | None:
    try:
        a, b = aspect.split(":")
        return float(a) / float(b)
    except (ValueError, ZeroDivisionError):
        return None


def frame_grid(video: Path, dest: Path, seconds: float | None) -> Path | None:
    """12 evenly spaced frames in a 4x3 grid, 320 px wide each."""
    seconds = seconds or 5.0
    fps = 12.0 / max(seconds, 0.5)
    try:
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-i", str(video),
                "-vf", f"fps={fps:.5f},scale=320:-2,tile=4x3:padding=4:color=white",
                "-frames:v", "1", "-q:v", "4", str(dest),
            ],
            capture_output=True,
            timeout=180,
            check=True,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    return dest if dest.is_file() else None


def check_video(path: Path, spec: dict) -> dict:
    info = probe(str(path), timeout=60)
    asked = {
        "duration": spec["duration"],
        "resolution": spec["resolution"],
        "aspect": spec["aspect"],
        "audio": spec.get("audio"),
    }
    got = {
        "duration": round(info["seconds"], 2) if "seconds" in info else None,
        "width": info.get("width"),
        "height": info.get("height"),
        "has_audio": info.get("has_audio"),
    }
    mismatches = []
    if not info:
        mismatches.append("could not read the delivered file with ffprobe")
    if got["duration"] is not None and abs(got["duration"] - spec["duration"]) > 1.0:
        mismatches.append(f"length {got['duration']} s, asked {spec['duration']} s")
    w, h = got["width"], got["height"]
    if w and h:
        short = min(w, h)
        want = RES_SHORT_SIDE.get(spec["resolution"])
        if want:
            # Square/other shapes may keep the 16:9 pixel count instead of the short side (640x640 for 480p).
            area = want * want * 16 / 9
            if abs(short - want) / want > 0.12 and abs(w * h - area) / area > 0.15:
                mismatches.append(f"size {w}x{h}, asked {spec['resolution']}")
        ratio = _ratio(spec["aspect"])
        frame_led = bool(spec.get("first_frame"))
        if ratio and not frame_led and abs((w / h) - ratio) / ratio > 0.04:
            mismatches.append(f"shape {w}x{h}, asked {spec['aspect']}")
    if spec.get("audio") == "on" and got["has_audio"] is False:
        mismatches.append("no sound, asked for sound")
    if spec.get("audio") == "off" and got["has_audio"]:
        mismatches.append("has sound, asked for none")
    return {"asked": asked, "got": got, "mismatches": mismatches, "ok": not mismatches}


def check_image(path: Path, spec: dict) -> dict:
    info = probe(str(path), timeout=30)
    w, h = info.get("width"), info.get("height")
    asked = {k: spec.get(k) for k in ("aspect", "resolution", "size", "format") if spec.get(k)}
    got = {"width": w, "height": h, "type": path.suffix.lstrip(".")}
    mismatches = []
    if not (w and h):
        mismatches.append("could not read the image size")
    else:
        size = spec.get("size")
        if size and size != "auto":
            sw, sh = (int(x) for x in size.split("x"))
            if (w, h) != (sw, sh):
                mismatches.append(f"size {w}x{h}, asked {size}")
        else:
            ratio = _ratio(spec.get("aspect") or "")
            if ratio and spec.get("format") != "gif" and abs((w / h) - ratio) / ratio > 0.04:
                mismatches.append(f"shape {w}x{h}, asked {spec['aspect']}")
            long_side = IMAGE_LONG_SIDE.get(spec.get("resolution") or "")
            if long_side and spec.get("format") != "gif" and max(w, h) < long_side * 0.85:
                mismatches.append(f"size {w}x{h}, asked {spec['resolution']}")
    if spec.get("format") == "gif" and got["type"] != "gif":
        mismatches.append(f"got a {got['type']}, asked for a GIF")
    return {"asked": asked, "got": got, "mismatches": mismatches, "ok": not mismatches}
