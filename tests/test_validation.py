import pytest

from ivg import catalog, plan
from ivg.paths import IvgError


def bad(raw, kind="video"):
    raw.setdefault("prompt", "x")
    with pytest.raises(IvgError) as err:
        plan.video_spec(raw) if kind == "video" else plan.image_spec(raw)
    return str(err.value)


def test_minimax_rules(media_dir):
    img = str(media_dir / "face.png")
    assert "16:9 or 9:16" in bad({"model": "minimax-h3", "duration": 10, "aspect": "1:1"})
    assert "end frame" in bad({"model": "minimax-h3", "duration": 5, "first_frame": img})
    assert "2-8 s" in bad({"model": "minimax-h3", "duration": 10, "first_frame": img, "last_frame": img})
    assert "sets its own resolution" in bad({"model": "minimax-h3", "resolution": "720p"})
    assert "at most 7 reference images" in bad({"model": "minimax-h3", "duration": 10, "refs": [img] * 8})
    spec = plan.video_spec({"model": "minimax-h3", "prompt": "x", "duration": 20})
    assert spec["resolution"] == "672p"
    spec = plan.video_spec({"model": "minimax-h3", "prompt": "x", "last_frame": img, "duration": 5})
    assert spec["last_frame"]["type"] == "image"


def test_kling_rules(media_dir):
    img = str(media_dir / "face.png")
    assert "6 s" in bad({"model": "kling-4.0", "duration": 5, "refs": [img]})
    assert "drop --audio off" in bad({"model": "kling-4.0", "refs": [img], "audio": "off"})
    spec = plan.video_spec({"model": "kling-4.0", "prompt": "x @image1", "refs": [img]})
    assert spec["duration"] == 6
    spec = plan.video_spec({"model": "kling-4.0-flash", "prompt": "x", "refs": [img]})
    assert spec["duration"] == 11
    spec = plan.video_spec({"model": "kling-4.0-flash", "prompt": "x", "first_frame": img, "last_frame": img})
    with pytest.raises(IvgError) as err:
        plan.quote(spec)
    assert str(err.value) == "Kling 4.0 Flash can't do this: no end frame."


def test_frames_and_refs_dont_mix(media_dir):
    img = str(media_dir / "face.png")
    assert "can't be mixed" in bad({"model": "seedance-2.5", "first_frame": img, "refs": [img]})


def test_tags(media_dir):
    img = str(media_dir / "face.png")
    assert "@image2" in bad({"model": "seedance-2.5", "prompt": "a @image2", "refs": [img]})
    assert catalog.convert_tags("use @image1 and @Image2", "kling") == "use image_1 and image_2"
    assert catalog.convert_tags("use @image1 @video1 @audio2", "kovapi") == "use @Image1 @Video1 @Audio2"


def test_kovapi_limits(media_dir):
    img = str(media_dir / "face.png")
    assert "only works with seedance-2.5" in bad({"model": "seedance-2.5-flash", "kovapi": True})
    assert "720p" in bad({"model": "seedance-2.5", "kovapi": True, "resolution": "1080p"})
    assert "aspect" in bad({"model": "seedance-2.5", "kovapi": True, "aspect": "1:1"})
    assert "start/end" in bad({"model": "seedance-2.5", "kovapi": True, "first_frame": img})
    assert "at most 9 reference images" in bad({"model": "seedance-2.5", "kovapi": True, "refs": [img] * 10})
    assert "always has sound" in bad({"model": "seedance-2.5", "kovapi": True, "audio": "off"})
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "kovapi": True, "duration": 30, "aspect": "9:16"})
    assert spec["kovapi"] and spec["resolution"] == "720p"


def test_kovapi_audio_needs_image(media_dir, monkeypatch):
    from ivg import pricing

    monkeypatch.setattr(pricing, "kovapi_price_usd", lambda model="x", table=None: 1.5)
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "kovapi": True, "refs": [str(media_dir / "tune.mp3")]})
    with pytest.raises(IvgError) as err:
        plan.quote(spec)
    assert "needs a reference image" in str(err.value)
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x", "kovapi": True,
                            "refs": [str(media_dir / "face.png"), str(media_dir / "tune.mp3")]})
    quote = plan.quote(spec)
    assert quote["route"]["provider"] == "kovapi" and quote["over_limit"] is False


def test_seedance_ref_video_length(media_dir):
    clip = str(media_dir / "clip.mp4")
    spec = plan.video_spec({"model": "seedance-2.5", "prompt": "x @video1", "refs": [clip]})
    assert spec["refs"][0]["seconds"] == pytest.approx(6, abs=0.2)
    assert "30 s" in bad({"model": "seedance-2.5", "refs": [clip] * 6})


def test_image_validation(media_dir):
    img = str(media_dir / "face.png")
    assert "has no setting" in bad({"model": "nano-banana-3", "stylize": 5}, "image")
    assert "one of" in bad({"model": "nano-banana-3", "resolution": "16K"}, "image")
    assert "text only" in bad({"model": "gpt-image-2.6-flare", "format": "gif", "refs": [img]}, "image")
    assert "1.5K" in bad({"model": "seedream-5.5", "resolution": "1.5K", "aspect": "16:9"}, "image")
    assert "at most 9" in bad({"model": "seedream-5.5", "aspect": "16:9", "refs": [img] * 10}, "image")
    assert "3000" in bad({"model": "mj-v8.2", "prompt": "a" * 2900, "refs": [img]}, "image")
    assert "between 0 and 1000" in bad({"model": "mj-v8.2", "params": {"stylize": "5000"}}, "image")
    spec = plan.image_spec({"model": "mj-v8.2", "prompt": "x", "params": {"stylize": "250", "raw": "yes"}})
    assert spec["stylize"] == 250 and spec["raw"] is True
    spec = plan.image_spec({"model": "gpt-image-2.6-sunburst", "prompt": "x"})
    assert spec["quality"] == "max" and spec["resolution"] == "2K"


def test_unknown_model():
    assert "Unknown video model" in bad({"model": "sora"})
    assert "is an image model" in bad({"model": "nano-banana-3"})


def test_sync_task_not_repeated(monkeypatch):
    from ivg import sync

    report = {"major": ["seedance-2.5 Line E: missing"]}
    calls = []

    class Done:
        returncode = 0
        stdout = stderr = ""

    monkeypatch.setattr(sync.subprocess, "run", lambda *a, **k: calls.append(a) or Done())
    assert not sync.already_reported(report)
    assert sync.todoist_task(report) == "task added, due today"
    assert sync.already_reported(report)
    assert not sync.already_reported({"major": ["something else"]})
    assert len(calls) == 1
