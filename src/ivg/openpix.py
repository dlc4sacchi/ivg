"""OpenPix (漫小白) API client: images, unified video v2, uploads."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from ivg import net
from ivg.paths import openpix_key

BASE = "https://openpix.cc"
TASK_RE = re.compile(r"[A-Za-z0-9_-]{4,200}")
UPLOAD_URL_RE = re.compile(r"https://openpix\.cc/v2/video-inputs/[a-f0-9]{64}")


class Rejected(Exception):
    """The provider refused the request before accepting it: nothing was charged."""

    def __init__(self, status: int, message: str, code: str = ""):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.code = code
        self.message = message


class Uncertain(Exception):
    """We don't know whether the provider accepted (and charged) the request."""


def _error_text(reply: net.Response) -> tuple[str, str]:
    data = reply.json()
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)[:500], str(error.get("code") or error.get("type") or "")
    if isinstance(error, str):
        return error[:500], ""
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])[:500], str(data.get("code") or "")
    return reply.body[:300].decode("utf-8", "replace"), ""


class OpenPix:
    def __init__(self, key: str | None = None):
        self.key = key or openpix_key()

    # ---------------------------------------------------------------- images

    def image_submit(self, body: dict, edit: bool) -> str:
        """POST once. Returns the task id. Raises Rejected or Uncertain."""
        path = "/v1/images/" + ("edits" if edit else "generations") + "/async"
        try:
            reply = net.call("POST", BASE + path, key=self.key, json_body=body, timeout=120)
        except net.NetworkError as error:
            raise Uncertain(str(error)) from error
        if reply.status in (200, 201, 202):
            data = reply.json()
            task = data.get("task_id") or data.get("id")
            if isinstance(task, str) and TASK_RE.fullmatch(task):
                return task
            raise Uncertain(f"accepted but no task id in reply (HTTP {reply.status})")
        if reply.status >= 500:
            raise Uncertain(f"HTTP {reply.status}")
        message, code = _error_text(reply)
        raise Rejected(reply.status, message, code)

    def image_task(self, task_id: str) -> dict:
        status, data = net.get_json(f"{BASE}/v1/images/tasks/{task_id}", key=self.key)
        if status != 200:
            raise net.NetworkError(f"image task lookup HTTP {status}")
        return data

    def gemini_generate(self, model: str, body: dict) -> dict:
        """Native Gemini generateContent (synchronous)."""
        try:
            reply = net.call(
                "POST",
                f"{BASE}/v1beta/models/{model}:generateContent",
                key=self.key,
                json_body=body,
                timeout=600,
                max_bytes=256 * 1024 * 1024,
            )
        except net.NetworkError as error:
            raise Uncertain(str(error)) from error
        if reply.status == 200:
            return reply.json()
        if reply.status >= 500:
            raise Uncertain(f"HTTP {reply.status}")
        message, code = _error_text(reply)
        raise Rejected(reply.status, message, code)

    # ----------------------------------------------------------------- video

    def video_submit(self, request_id: str, body: dict) -> dict:
        """POST /v2/videos/requests/{request_id}. Returns the receipt.

        Raises Rejected for a clear refusal; network trouble returns {} so the
        caller checks the same receipt later (never resend).
        """
        try:
            reply = net.call("POST", f"{BASE}/v2/videos/requests/{request_id}", key=self.key, json_body=body, timeout=90)
        except net.NetworkError:
            return {}
        data = reply.json()
        if reply.status in (200, 201, 202, 409, 429) or reply.status >= 500:
            return data if isinstance(data, dict) else {}
        message, code = _error_text(reply)
        raise Rejected(reply.status, message, code)

    def video_receipt(self, request_id: str) -> tuple[int, dict]:
        reply = net.call("GET", f"{BASE}/v2/videos/requests/{request_id}", key=self.key, timeout=40)
        return reply.status, reply.json()

    def video_task(self, remote_id: str) -> tuple[int, dict, float]:
        reply = net.call("GET", f"{BASE}/v2/videos/{remote_id}", key=self.key, timeout=40)
        return reply.status, reply.json(), reply.retry_after(5)

    def video_download(self, remote_id: str, dest: Path, fallback_url: str | None = None) -> str:
        try:
            return net.download(
                f"{BASE}/v2/videos/{remote_id}/content",
                dest,
                key=self.key,
                key_origin=BASE,
                check_head=net.sniff_mp4,
                timeout=180,
            )
        except net.NetworkError:
            if not fallback_url:
                raise
            return net.download(fallback_url, dest, check_head=net.sniff_mp4, timeout=180)

    # --------------------------------------------------------------- uploads

    def upload(self, path: Path, mime: str) -> str:
        """Chunked upload of a local file; returns its https URL (valid ~24 h)."""
        size = path.stat().st_size
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            reply = net.call(
                "POST",
                f"{BASE}/v2/video-uploads",
                key=self.key,
                json_body={"sha256": digest, "bytes": size, "mime": mime},
                timeout=60,
            )
            if reply.status != 200:
                message, _ = _error_text(reply)
                raise net.NetworkError(f"upload start HTTP {reply.status}: {message}")
            result = reply.json()
            upload_id = result.get("id")
            step = result.get("chunk_bytes")
            if not isinstance(upload_id, str) or not re.fullmatch(r"[a-f0-9]{40}", upload_id):
                raise net.NetworkError("upload: unexpected upload id")
            if type(step) is not int or not 0 < step <= 4 * 1024 * 1024:
                raise net.NetworkError("upload: unexpected chunk size")
            while not result.get("url"):
                offset = result.get("offset")
                if type(offset) is not int or not 0 <= offset < size:
                    raise net.NetworkError("upload: unexpected offset")
                handle.seek(offset)
                reply = net.call(
                    "PUT",
                    f"{BASE}/v2/video-uploads/{upload_id}/{offset}",
                    key=self.key,
                    data=handle.read(step),
                    content_type="application/octet-stream",
                    timeout=180,
                )
                if reply.status != 200:
                    raise net.NetworkError(f"upload chunk HTTP {reply.status}")
                new = reply.json()
                if not new.get("url") and new.get("offset", -1) <= offset:
                    raise net.NetworkError("upload did not advance")
                result = new
        url = result["url"]
        if not UPLOAD_URL_RE.fullmatch(url):
            raise net.NetworkError("upload: unexpected media URL")
        return url

    # --------------------------------------------------------------- account

    def balance_credits(self) -> float:
        """Account balance in credits. Needs the account login in ~/.config/ivg/openpix-account.json:
        an unlimited key can't see its own account's balance."""
        import json

        from ivg.paths import IvgError, config_dir

        path = config_dir() / "openpix-account.json"
        if not path.is_file():
            raise IvgError(f"Balance needs the OpenPix login in {path}.", code="no_key")
        account = json.loads(path.read_text())
        site = "https://manxiaobai.top"
        reply = net.call("POST", f"{site}/api/user/login?turnstile=", timeout=30,
                         json_body={"username": account["username"], "password": account["password"]})
        data = reply.json().get("data") or {}
        token, user = data.get("access_token"), (data.get("user") or {}).get("id")
        if reply.status != 200 or not token or not user:
            raise net.NetworkError(f"OpenPix login failed (HTTP {reply.status})")
        reply = net.call("GET", f"{site}/api/user/self", timeout=30,
                         extra_headers={"Authorization": "Bearer " + token, "New-Api-User": str(user)})
        quota = (reply.json().get("data") or {}).get("quota")
        if reply.status != 200 or quota is None:
            raise net.NetworkError(f"OpenPix balance lookup failed (HTTP {reply.status})")
        return quota / 500000
