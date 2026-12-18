"""KovAPI client: Veo 3.1, and the backup route for every other model KovAPI also sells."""

from __future__ import annotations

from ivg import net
from ivg.openpix import Rejected, Uncertain, _error_text
from ivg.paths import kovapi_key

BASE = "https://kovapi.com"


class KovAPI:
    def __init__(self, key: str | None = None):
        self.key = key or kovapi_key()

    def balance_usd(self) -> float:
        status, data = net.get_json(f"{BASE}/v1/usage", key=self.key)
        if status != 200:
            raise net.NetworkError(f"KovAPI usage HTTP {status}")
        return float((data.get("balance") or {}).get("usd", 0))

    def submit(self, kind: str, body: dict) -> str:
        """POST once; returns the job id. Raises Rejected (nothing charged) or Uncertain (may have been taken)."""
        path = "images" if kind == "image" else "videos"
        try:
            reply = net.call("POST", f"{BASE}/v1/{path}/generations", key=self.key, json_body=body,
                             timeout=180 if kind == "image" else 600, max_bytes=4 * 1024 * 1024)
        except net.NetworkError as error:
            raise Uncertain(str(error)) from error
        if reply.status in (200, 201, 202):
            job_id = reply.json().get("id")
            if isinstance(job_id, str) and job_id:
                return job_id
            raise Uncertain("accepted but no job id in reply")
        if reply.status >= 500 and reply.status not in (502, 503):
            raise Uncertain(f"HTTP {reply.status}")
        message, code = _error_text(reply)
        raise Rejected(reply.status, message, code)

    def job(self, kind: str, job_id: str) -> dict:
        path = "images" if kind == "image" else "videos"
        status, data = net.get_json(f"{BASE}/v1/{path}/jobs/{job_id}", key=self.key)
        if status != 200:
            raise net.NetworkError(f"KovAPI job lookup HTTP {status}")
        return data
