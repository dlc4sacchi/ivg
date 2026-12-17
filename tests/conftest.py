import subprocess
from pathlib import Path

import pytest

from ivg import catalog, net, rates


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    """No network: bundled snapshots for prices and line limits, fixed rates."""
    monkeypatch.setenv("IVG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IVG_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("IVG_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("IVG_OPENPIX_KEY", "test-key")
    monkeypatch.delenv("IVG_KOVAPI_KEY", raising=False)

    def no_net(*args, **kwargs):
        raise net.NetworkError("offline test")

    monkeypatch.setattr(net, "get_json", no_net)
    monkeypatch.setattr(net, "call", no_net)
    fixed = {"CNY": 0.6189, "USD": 4.1325}
    monkeypatch.setattr(rates, "rate", lambda c: {"currency": c, "pln": fixed[c.upper()], "date": "2026-12-11", "source": "test"})
    catalog._caps_memo = None
    yield
    catalog._caps_memo = None


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=orange:s=1024x1024", "-frames:v", "1",
                    str(d / "face.png")], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=1280x720:d=6", "-f", "lavfi", "-i",
                    "sine=d=6", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(d / "clip.mp4")], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=1280x720:d=5", "-f", "lavfi", "-i",
                    "sine=d=5", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(d / "result.mp4")], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=5", str(d / "tune.mp3")], check=True)
    return Path(d)
