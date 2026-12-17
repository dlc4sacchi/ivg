"""Temporary public links on Google Drive for KovAPI reference videos/audio.

KovAPI has no upload endpoint, so local reference videos and audio go to the
`ivg-refs` folder of the configured Google Drive account, shared as
anyone-with-the-link reader (not discoverable), byte-checked without auth, and
deleted when the job ends. Uses the gws CLI (see `paths.gws_command`).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from ivg import net
from ivg.paths import IvgError, cache_dir, gws_command

FOLDER = "ivg-refs"


def _gws(*args: str, timeout: float = 600, cwd: Path | None = None) -> dict:
    command = gws_command()
    exe = shutil.which(command) or str(Path.home() / ".local" / "bin" / command)
    try:
        proc = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, cwd=cwd)
    except (OSError, subprocess.SubprocessError) as error:
        raise IvgError(f"Google Drive tool failed: {error}", code="drive") from error
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-1:] or ["no output"]
        raise IvgError(f"Google Drive tool failed: {tail[0][:300]}", code="drive")
    text = proc.stdout.strip()
    if not text:
        return {}
    start = text.find("{")
    try:
        return json.loads(text[start:]) if start >= 0 else {}
    except ValueError:
        return {}


def folder_id() -> str:
    memo = cache_dir() / "drive-folder.json"
    if memo.is_file():
        try:
            return json.loads(memo.read_text())["id"]
        except (ValueError, KeyError):
            pass
    query = f"name='{FOLDER}' and mimeType='application/vnd.google-apps.folder' and trashed=false and 'root' in parents"
    found = _gws("drive", "files", "list", "--params", json.dumps({"q": query, "fields": "files(id,name)"}))
    files = found.get("files") or []
    if files:
        fid = files[0]["id"]
    else:
        made = _gws(
            "drive", "files", "create",
            "--json", json.dumps({"name": FOLDER, "mimeType": "application/vnd.google-apps.folder"}),
            "--params", json.dumps({"fields": "id"}),
        )
        fid = made["id"]
    memo.write_text(json.dumps({"id": fid}))
    return fid


def share_file(path: Path, mime: str) -> dict:
    """Upload, share by link, verify bytes. Returns {'file_id', 'url'}."""
    parent = folder_id()
    made = _gws(
        "drive", "files", "create",
        "--params", json.dumps({"fields": "id,size,md5Checksum"}),
        "--json", json.dumps({"name": path.name, "parents": [parent]}),
        "--upload", path.name,
        "--upload-content-type", mime,
        cwd=path.parent,  # gws only uploads files under its working directory
    )
    file_id = made.get("id")
    if not file_id:
        raise IvgError("Drive upload returned no file id.", code="drive")
    try:
        _gws(
            "drive", "permissions", "create",
            "--params", json.dumps({"fileId": file_id}),
            "--json", json.dumps({"type": "anyone", "role": "reader", "allowFileDiscovery": False}),
        )
        meta = _gws("drive", "files", "get", "--params", json.dumps({"fileId": file_id, "fields": "resourceKey,webContentLink"}))
        url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
        if meta.get("resourceKey"):
            url += f"&resourcekey={meta['resourceKey']}"
        local = hashlib.sha256(path.read_bytes()).hexdigest()
        candidates = [url] + ([meta["webContentLink"]] if meta.get("webContentLink") else [])
        for candidate in candidates:
            if _verify(candidate, local):
                return {"file_id": file_id, "url": candidate}
        raise IvgError(f"Drive link for {path.name} did not return the same bytes.", code="drive")
    except Exception:
        delete(file_id)
        raise


def _verify(url: str, sha256: str) -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "check"
        try:
            got = net.download(url, target, timeout=120)
        except net.NetworkError:
            return False
        return got == sha256


def delete(file_id: str) -> bool:
    try:
        _gws("drive", "files", "delete", "--params", json.dumps({"fileId": file_id}))
        return True
    except IvgError:
        return False
