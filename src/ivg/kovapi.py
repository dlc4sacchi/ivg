"""KovAPI client: only Seedance 2.5 Special (seedance-2.5-30s), opt-in via --kovapi."""

from __future__ import annotations

from pathlib import Path

from ivg import net
from ivg.openpix import Rejected, Uncertain, _error_text
from ivg.paths import kovapi_key

BASE = "https://kovapi.com"
MODEL = "seedance-2.5-30s"


class KovAPI:
    def __init__(self, key: str | None = None):
        self.key = key or kovapi_key()

    def balance_usd(self) -> float:
        status, data = net.get_json(f"{BASE}/v1/usage", key=self.key)
        if status != 200:
            raise net.NetworkError(f"KovAPI usage HTTP {status}")
        return float((data.get("balance") or {}).get("usd", 0))

    def submit(self, body: dict) -> str:
        """POST once; returns the job id. Raises Rejected or Uncertain."""
        try:
            reply = net.call("POST", f"{BASE}/v1/videos/generations", key=self.key, json_body=body, timeout=240,
                             max_bytes=4 * 1024 * 1024)
        except net.NetworkError as error:
            raise Uncertain(str(error)) from error
        if reply.status in (200, 202):
            job_id = reply.json().get("id")
            if isinstance(job_id, str) and job_id:
                return job_id
            raise Uncertain("accepted but no job id in reply")
        if reply.status >= 500 and reply.status != 503:
            raise Uncertain(f"HTTP {reply.status}")
        message, code = _error_text(reply)
        raise Rejected(reply.status, message, code)

    def job(self, job_id: str) -> dict:
        status, data = net.get_json(f"{BASE}/v1/videos/jobs/{job_id}", key=self.key)
        if status != 200:
            raise net.NetworkError(f"KovAPI job lookup HTTP {status}")
        return data

    def download(self, url: str, dest: Path) -> str:
        return net.download(url, dest, check_head=net.sniff_mp4, timeout=180)
