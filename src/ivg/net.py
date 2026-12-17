"""Small HTTP helpers on the standard library.

Redirects are never followed automatically, so a key is only ever sent to the
exact origin it belongs to.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ivg import __version__

USER_AGENT = f"ivg/{__version__}"


class NetworkError(Exception):
    """The request may or may not have reached the server."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = build_opener(_NoRedirect())


@dataclass
class Response:
    status: int
    headers: dict
    body: bytes

    def json(self):
        if not self.body:
            return {}
        try:
            return json.loads(self.body)
        except ValueError:
            return {}

    def retry_after(self, default: float = 5.0) -> float:
        value = self.headers.get("retry-after", "")
        if value.isdigit() and len(value) < 6:
            return float(value)
        return default


def origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def call(
    method: str,
    url: str,
    *,
    key: str | None = None,
    json_body=None,
    data: bytes | None = None,
    content_type: str | None = None,
    timeout: float = 60,
    max_bytes: int = 32 * 1024 * 1024,
    extra_headers: dict | None = None,
) -> Response:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        content_type = "application/json"
    if content_type:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    request = Request(url, data=data, headers=headers, method=method)
    try:
        reply = _opener.open(request, timeout=timeout)
    except HTTPError as error:
        reply = error
    except (URLError, TimeoutError, ConnectionError, OSError) as error:
        raise NetworkError(f"{method} {origin(url)}: {type(error).__name__}: {error}") from error
    try:
        with reply:
            body = reply.read(max_bytes + 1)
            hdrs = {k.lower(): v for k, v in reply.headers.items()}
            return Response(reply.status if hasattr(reply, "status") else reply.code, hdrs, body)
    except (TimeoutError, ConnectionError, OSError) as error:
        raise NetworkError(f"{method} {origin(url)}: reading reply failed: {error}") from error


def get_json(url: str, *, key: str | None = None, timeout: float = 40, tries: int = 3):
    """GET with retries on 429/5xx/network errors. Returns (status, json)."""
    delay = 2.0
    last: Exception | None = None
    for attempt in range(tries):
        try:
            reply = call("GET", url, key=key, timeout=timeout)
        except NetworkError as error:
            last = error
            time.sleep(delay)
            delay *= 2
            continue
        if reply.status == 429 or reply.status >= 500:
            last = NetworkError(f"GET {origin(url)} HTTP {reply.status}")
            if attempt < tries - 1:
                time.sleep(min(30, reply.retry_after(delay)))
                delay *= 2
            continue
        return reply.status, reply.json()
    raise last or NetworkError("GET failed")


def download(
    url: str,
    dest: Path,
    *,
    key: str | None = None,
    key_origin: str | None = None,
    max_bytes: int = 2 * 1024 * 1024 * 1024,
    check_head=None,
    timeout: float = 120,
) -> str:
    """Stream url to dest (atomic). Sends the key only to key_origin.

    check_head(first_bytes) raises if the file is not what we expect.
    Returns the sha256 of the file.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".part")
    current = url
    for _ in range(6):
        parts = urlsplit(current)
        if parts.scheme not in ("https", "http") or parts.username or not parts.hostname:
            raise NetworkError("download URL is not a plain http(s) address")
        headers = {"User-Agent": USER_AGENT}
        if key and key_origin and origin(current) == key_origin:
            headers["Authorization"] = "Bearer " + key
        try:
            reply = _opener.open(Request(current, headers=headers), timeout=timeout)
        except HTTPError as error:
            reply = error
        except (URLError, TimeoutError, ConnectionError, OSError) as error:
            raise NetworkError(f"download from {origin(current)} failed: {error}") from error
        with reply:
            status = reply.status if hasattr(reply, "status") else reply.code
            if status in (301, 302, 303, 307, 308) and reply.headers.get("Location"):
                current = urljoin(current, reply.headers["Location"])
                continue
            if status != 200:
                raise NetworkError(f"download from {origin(current)}: HTTP {status}")
            digest = hashlib.sha256()
            size = 0
            try:
                head = reply.read(64)
                if check_head:
                    check_head(head)
                with partial.open("wb") as handle:
                    chunk = head
                    while chunk:
                        size += len(chunk)
                        if size > max_bytes:
                            raise NetworkError("download is larger than allowed")
                        digest.update(chunk)
                        handle.write(chunk)
                        chunk = reply.read(256 * 1024)
                length = reply.headers.get("Content-Length", "")
                if length.isdigit() and int(length) != size:
                    raise NetworkError("download was cut short")
            except (TimeoutError, ConnectionError, OSError) as error:
                partial.unlink(missing_ok=True)
                if isinstance(error, NetworkError):
                    raise
                raise NetworkError(f"download interrupted: {error}") from error
            except Exception:
                partial.unlink(missing_ok=True)
                raise
            os.replace(partial, dest)
            return digest.hexdigest()
    raise NetworkError("too many redirects")


def sniff_image(head: bytes) -> str:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    raise NetworkError("result is not a PNG, JPEG, WEBP or GIF image")


def sniff_mp4(head: bytes) -> str:
    if head[4:8] != b"ftyp":
        raise NetworkError("result is not an MP4 video")
    return "mp4"
